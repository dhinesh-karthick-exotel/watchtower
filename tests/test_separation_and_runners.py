"""User separation, pinned runners, interruptions, revocation, and 5 runners at once."""
import asyncio
from datetime import timedelta

import httpx
from sqlalchemy import select

from app import services as S
from app.db import utcnow
from app.models import Action, Run, Task
from app.seed import DEMO_TASK
from tests.conftest import add_user, browser, claim_and_handle, engine, pair_runner, run
from tests.test_e2e import EMAIL, get_run, start_run

ASHA, RAVI = "asha@example.com", "ravi@example.com"


def test_runner_only_gets_its_own_users_runs(app):
    ravi_runner = pair_runner(app, RAVI)
    start_run(app, ASHA)
    assert run(ravi_runner.claim()) is None


def test_user_cannot_see_or_approve_other_users_runs(app):
    asha_runner = pair_runner(app, ASHA)
    eng, _ = engine(asha_runner, [("tool", "gmail.send_message", EMAIL)])
    _, run_id = start_run(app, ASHA)
    run(claim_and_handle(asha_runner, eng))
    with app.state.Session() as db:
        action_id = db.scalar(select(Action.id).where(Action.run_id == run_id))

    ravi = browser(app, RAVI)
    assert ravi.get(f"/runs/{run_id}").status_code == 404
    assert ravi.post(f"/actions/{action_id}/decide", data={"decision": "approve"}).status_code == 404
    assert "Acme" not in ravi.get("/").text and "Acme" not in ravi.get("/settings").text
    assert get_run(app, run_id).status == "waiting_approval"


def test_account_list_is_checked_in_app_and_runner(app):
    c = browser(app, ASHA)
    r = c.post("/tasks/1/run", data={"in_account": "Initech", "in_request": "x"})
    assert r.status_code == 403  # app check: Initech is Ravi's account

    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "sf.get_account", {"account": "Initech"}), ("final", "x")])
    start_run(app, ASHA)
    run(claim_and_handle(client, eng))
    assert fake.tool_results[0][1].startswith("DENIED") and "not in your account list" in fake.tool_results[0][1]


def test_started_run_is_pinned_to_its_runner(app):
    laptop1, laptop2 = pair_runner(app, ASHA), pair_runner(app, ASHA)
    eng, _ = engine(laptop1, [("tool", "gmail.send_message", EMAIL), ("final", "x")])
    c, run_id = start_run(app)
    run(claim_and_handle(laptop1, eng))
    with app.state.Session() as db:
        action_id = db.scalar(select(Action.id).where(Action.run_id == run_id))
    c.post(f"/actions/{action_id}/decide", data={"decision": "approve"})
    assert run(laptop2.claim()) is None  # the Claude session lives on laptop 1
    assert run(laptop1.claim()) is not None


def test_runner_offline_shows_waiting_label(app):
    c, run_id = start_run(app)
    assert "Waiting for Asha&#39;s laptop" in c.get(f"/runs/{run_id}").text


def test_runner_stops_mid_run_is_interrupted_and_never_retries_action(app):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "resumed")])
    c, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    with app.state.Session() as db:
        action_id = db.scalar(select(Action.id).where(Action.run_id == run_id))
    c.post(f"/actions/{action_id}/decide", data={"decision": "approve"})

    # The runner claims the resume and starts executing, then dies (no heartbeat, no finish).
    assert run(client.claim()) is not None
    assert run(client.start_action(action_id)) is not None
    with app.state.Session() as db:
        db.get(Run, run_id).lease_until = utcnow() - timedelta(seconds=1)
        db.commit()
        assert S.sweep_leases(db) == 1
        assert db.get(Run, run_id).status == "interrupted"
        assert db.get(Action, action_id).status == "check_manually"
    assert "check it by hand" in c.get(f"/runs/{run_id}").text

    # The user presses Resume. The action is not executed again.
    c.post(f"/runs/{run_id}/resume")
    bundle = run(claim_and_handle(client, eng))
    assert bundle.resume.kind == "interrupted"
    assert run(client.start_action(action_id)) is None
    assert get_run(app, run_id).status == "done"


def test_revoked_runner_is_rejected(app):
    client = pair_runner(app, ASHA)
    c = browser(app, ASHA)
    with app.state.Session() as db:
        from app.models import Runner
        rid = db.scalar(select(Runner.id))
    c.post(f"/settings/runners/{rid}/revoke")
    try:
        run(client.claim())
        assert False, "should be rejected"
    except httpx.HTTPStatusError as e:
        assert e.response.status_code == 401


def test_pairing_code_works_once(app):
    with app.state.Session() as db:
        from app.models import User
        code = S.new_pairing_code(db, db.scalar(select(User).where(User.email == ASHA)))
        S.pair(db, code, "laptop")
        try:
            S.pair(db, code, "laptop-2")
            assert False
        except Exception as e:
            assert "invalid or expired" in str(e.detail)


def test_five_runners_run_at_the_same_time(app):
    emails = [ASHA, RAVI]
    for i in range(3):
        add_user(app, f"u{i}@example.com", f"User{i}", [f"Account{i}"])
        emails.append(f"u{i}@example.com")
    accounts = {ASHA: "Acme Corp", RAVI: "Initech", **{f"u{i}@example.com": f"Account{i}" for i in range(3)}}
    with app.state.Session() as db:  # give the new users the demo task
        from app.models import User
        for i in range(3):
            u = db.scalar(select(User).where(User.email == f"u{i}@example.com"))
            db.add(Task(owner_id=u.id, **DEMO_TASK))
        db.commit()

    pairs = []
    for e in emails:
        client = pair_runner(app, e)
        eng, _ = engine(client, [("tool", "sf.get_account", {"account": accounts[e]}) if e in (ASHA, RAVI)
                                 else ("tool", "platform.get_usage_trend", {"account": accounts[e]}),
                                 ("final", f"done for {e}")])
        with app.state.Session() as db:
            from app.models import User
            u = db.scalar(select(User).where(User.email == e))
            task_id = db.scalar(select(Task.id).where(Task.owner_id == u.id))
            S.create_run(db, u, task_id, {"account": accounts[e]})
        pairs.append((client, eng))

    async def all_at_once():
        await asyncio.gather(*[claim_and_handle(c, e) for c, e in pairs])
    run(all_at_once())
    with app.state.Session() as db:
        runs = db.scalars(select(Run)).all()
        assert len(runs) == 5 and all(r.status == "done" for r in runs)
        assert len({r.runner_id for r in runs}) == 5


def test_heartbeat_accepts_runner_status_with_connector_list(app):
    client = pair_runner(app, ASHA)
    run(client.heartbeat(None, {"mode": "live", "connectors": ["Gmail", "Atlassian MCP"]}))
    assert "Atlassian MCP" in browser(app, ASHA).get("/settings").text
